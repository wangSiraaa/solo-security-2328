"""送验台 + 答复台：在色样库之上另建的独立测色复验系统。

信任边界：
* 色样的 **真实归属** 只向受托存储进程（Plant）查证。送验 paperwork 声称的预约号 /
  实领编号一律以 Plant 的 page_provenance / request_owns_page 为准，送验台不自行认页。
* 测色库（本模块的 SQLite）只记录标尺、桥接证明、送验单、实测读数、证据链与签结，
  与客户逻辑配额账完全分账。
* **答复台（ResponseDesk）独立掌管**：供应商可复验的厂区、当前测色设备（机位）、
  经办供应商的标尺资格以及实际签结；送验台不能自批自结。

关键不变量：
* 同色双户：两张试印即便读出值相等，只要来自不同基准料（标尺）且无桥接证明 /
  当班重采样，就不能互相替结——裁决权在证据策略，不在“颜色像不像”。
* 换页攻击：送验单绑定的实领编号取自库房真实归属，调用方无法把另一卷（哪怕同 sha、
  同色位）的页挂到本预约号下；跨户领取直接查无此页。
* 一台机位一天只放一次实测（slot 唯一）；标尺资格被停用后，该机位不能再出读数、
  也不能签结。
"""

from __future__ import annotations

import json
import sqlite3
import uuid

from colorimetry import RulerScale, BridgeProof, ColorError, delta_e
from evidence_policy import get_policy


class DeskError(Exception):
    def __init__(self, code, message=""):
        self.code = code
        self.message = message or code
        super().__init__(f"{code}: {self.message}")


def _new_id(prefix):
    return f"{prefix}-" + uuid.uuid4().hex[:10]


class _DeskDB:
    """送验台与答复台共享的测色库（同一连接 / 同一文件即同一库）。"""

    def __init__(self, db_path=":memory:"):
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self._schema()
        self.conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES('day', '1')")
        self.conn.commit()

    def _schema(self):
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS suppliers(
                supplier_id TEXT PRIMARY KEY,
                plant_site TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS ruler_scales(
                ruler_id TEXT NOT NULL,
                method_id TEXT NOT NULL,
                drift_phase REAL NOT NULL,
                drift_amp REAL NOT NULL,
                noise REAL NOT NULL,
                tolerance REAL NOT NULL,
                PRIMARY KEY(ruler_id, method_id)
            );
            CREATE TABLE IF NOT EXISTS ruler_qualifications(
                supplier_id TEXT NOT NULL,
                ruler_id TEXT NOT NULL,
                method_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',   -- active|revoked
                revoked_at INTEGER,
                note TEXT,
                PRIMARY KEY(supplier_id, ruler_id, method_id)
            );
            CREATE TABLE IF NOT EXISTS machines(
                machine_id TEXT PRIMARY KEY,
                plant_site TEXT NOT NULL,
                supplier_id TEXT NOT NULL,
                current_ruler_id TEXT NOT NULL,
                current_method_id TEXT NOT NULL,
                shift_lo INTEGER,
                shift_hi INTEGER
            );
            CREATE TABLE IF NOT EXISTS machine_ruler_history(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                machine_id TEXT NOT NULL,
                ruler_id TEXT NOT NULL,
                method_id TEXT NOT NULL,
                switched_day INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS machine_slots(
                machine_id TEXT NOT NULL,
                slot_day INTEGER NOT NULL,
                tenant TEXT NOT NULL,
                submission_id TEXT NOT NULL,
                PRIMARY KEY(machine_id, slot_day)
            );
            CREATE TABLE IF NOT EXISTS bridges(
                bridge_id TEXT PRIMARY KEY,
                ruler_from TEXT NOT NULL,
                ruler_to TEXT NOT NULL,
                covered_lo INTEGER NOT NULL,
                covered_hi INTEGER NOT NULL,
                bad_lo INTEGER NOT NULL,
                bad_hi INTEGER NOT NULL,
                extra_residual REAL NOT NULL DEFAULT 0,
                tolerance REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS submissions(
                submission_id TEXT PRIMARY KEY,
                tenant TEXT NOT NULL,
                request_id TEXT NOT NULL,
                volume_id TEXT NOT NULL,
                page_no INTEGER NOT NULL,
                page_id TEXT NOT NULL,
                sha TEXT NOT NULL,
                hue_index INTEGER NOT NULL,
                machine_id TEXT NOT NULL,
                claimed_ruler_id TEXT NOT NULL,
                claimed_method_id TEXT NOT NULL,
                state TEXT NOT NULL,       -- open|admitted|held|signed_off
                policy TEXT NOT NULL,
                reference_kind TEXT,
                created_day INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS readings(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                submission_id TEXT NOT NULL,
                machine_id TEXT NOT NULL,
                ruler_id TEXT NOT NULL,
                method_id TEXT NOT NULL,
                hue_index INTEGER NOT NULL,
                lab TEXT NOT NULL,
                shot INTEGER NOT NULL,
                is_shift_sample INTEGER NOT NULL DEFAULT 0,
                day INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS evidence_rows(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                submission_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                detail TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rechecks(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                submission_id TEXT NOT NULL,
                admissible INTEGER NOT NULL,
                held INTEGER NOT NULL,
                delta_e REAL,
                within_tolerance INTEGER,
                reference_kind TEXT,
                ruler_path TEXT NOT NULL,
                day INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS signoffs(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                submission_id TEXT NOT NULL UNIQUE,
                supplier_id TEXT NOT NULL,
                machine_id TEXT NOT NULL,
                ruler_id TEXT NOT NULL,
                method_id TEXT NOT NULL,
                delta_e REAL NOT NULL,
                signed_day INTEGER NOT NULL,
                note TEXT
            );
            """
        )
        self.conn.commit()

    def day(self):
        return int(self.conn.execute(
            "SELECT value FROM meta WHERE key='day'").fetchone()[0])

    def advance_day(self, n=1):
        with self.conn:
            self.conn.execute(
                "UPDATE meta SET value=CAST(CAST(value AS INTEGER)+? AS TEXT)"
                " WHERE key='day'", (n,))
        return self.day()


class InspectionDesk:
    """送验台：受理送验、排机位实测、按证据策略复验，出复核材料但不签结。"""

    def __init__(self, plant, legacy=None, policy_name="retain_proven_history",
                 db_path=":memory:"):
        self.plant = plant
        self.legacy = legacy
        self.policy_name = policy_name
        self.db = _DeskDB(db_path)
        self.conn = self.db.conn

    # ----------------------------------------------------------- 日历
    def day(self):
        return self.db.day()

    def advance_day(self, n=1):
        return self.db.advance_day(n)

    # ----------------------------------------------------------- 标尺与桥接（测色事实）
    def register_ruler_scale(self, ruler_id, method_id, drift_phase,
                             drift_amp=2.4, noise=0.05, tolerance=1.0):
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO ruler_scales(ruler_id, method_id, drift_phase,"
                " drift_amp, noise, tolerance) VALUES(?,?,?,?,?,?)",
                (ruler_id, method_id, drift_phase, drift_amp, noise, tolerance))
        return {"ruler_id": ruler_id, "method_id": method_id}

    def register_bridge(self, bridge_id, ruler_from, ruler_to, covered_lo, covered_hi,
                        bad_lo, bad_hi, extra_residual=0.0, tolerance=1.0):
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO bridges(bridge_id, ruler_from, ruler_to,"
                " covered_lo, covered_hi, bad_lo, bad_hi, extra_residual, tolerance)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (bridge_id, ruler_from, ruler_to, covered_lo, covered_hi, bad_lo,
                 bad_hi, extra_residual, tolerance))
        return {"bridge_id": bridge_id, "from": ruler_from, "to": ruler_to}

    def _scale(self, ruler_id, method_id):
        r = self.conn.execute(
            "SELECT * FROM ruler_scales WHERE ruler_id=? AND method_id=?",
            (ruler_id, method_id)).fetchone()
        if r is None:
            raise DeskError("unknown_ruler", f"{ruler_id}/{method_id}")
        return RulerScale(r["ruler_id"], r["method_id"], r["drift_phase"],
                          r["drift_amp"], r["noise"], r["tolerance"])

    def _bridges(self, ruler_from, ruler_to):
        rows = self.conn.execute(
            "SELECT * FROM bridges WHERE ruler_from=? AND ruler_to=?",
            (ruler_from, ruler_to)).fetchall()
        return [BridgeProof(r["bridge_id"], r["ruler_from"], r["ruler_to"],
                            r["covered_lo"], r["covered_hi"], r["bad_lo"], r["bad_hi"],
                            r["extra_residual"], r["tolerance"]) for r in rows]

    # ----------------------------------------------------------- 机位预约（一机一天一次）
    def book_slot(self, machine_id, tenant, submission_id):
        m = self._machine(machine_id)
        day = self.day()
        try:
            with self.conn:
                self.conn.execute(
                    "INSERT INTO machine_slots(machine_id, slot_day, tenant, submission_id)"
                    " VALUES(?,?,?,?)", (machine_id, day, tenant, submission_id))
        except sqlite3.IntegrityError:
            existing = self.conn.execute(
                "SELECT * FROM machine_slots WHERE machine_id=? AND slot_day=?",
                (machine_id, day)).fetchone()
            raise DeskError(
                "no_slot_available",
                f"机位 {machine_id} 当日唯一实测已被 {existing['tenant']}/"
                f"{existing['submission_id']} 占用")
        return {"machine_id": machine_id, "day": day, "tenant": tenant,
                "submission_id": submission_id,
                "ruler_id": m["current_ruler_id"], "method_id": m["current_method_id"]}

    def _machine(self, machine_id):
        m = self.conn.execute(
            "SELECT * FROM machines WHERE machine_id=?", (machine_id,)).fetchone()
        if m is None:
            raise DeskError("unknown_machine", machine_id)
        return m

    def _require_slot(self, machine_id, tenant):
        day = self.day()
        slot = self.conn.execute(
            "SELECT * FROM machine_slots WHERE machine_id=? AND slot_day=?",
            (machine_id, day)).fetchone()
        if slot is None or slot["tenant"] != tenant:
            raise DeskError("no_slot_booked", f"{machine_id} day {day} for {tenant}")
        return slot

    def _require_qualified(self, machine_id, ruler_id, method_id):
        m = self._machine(machine_id)
        q = self.conn.execute(
            "SELECT * FROM ruler_qualifications WHERE supplier_id=? AND ruler_id=?"
            " AND method_id=?", (m["supplier_id"], ruler_id, method_id)).fetchone()
        if q is None or q["status"] != "active":
            raise DeskError("ruler_qualification_revoked",
                            f"供应商 {m['supplier_id']} 的 {ruler_id}/{method_id} 已停用")
        sup = self.conn.execute(
            "SELECT * FROM suppliers WHERE supplier_id=?", (m["supplier_id"],)).fetchone()
        if sup is None or not sup["active"]:
            raise DeskError("supplier_inactive", m["supplier_id"])
        return m

    # ----------------------------------------------------------- 受理送验（归属先裁）
    def submit(self, tenant, request_id, volume_id, page_no, hue_index, machine_id,
               claimed_ruler_id, claimed_method_id):
        """受理一张送验单。

        实领编号 / sha 全部取自库房真实归属，调用方无法声明另一卷的页：
        * 跨户领取 -> Plant 查无此页（no_such_page）；
        * 同户但把别的预约号的同色页拿来挂单 -> 归属预约号不符（page_not_from_this_order）。
        """
        self._machine(machine_id)  # 机位必须存在
        self._scale(claimed_ruler_id, claimed_method_id)
        prov = self.plant.page_provenance(tenant, volume_id, page_no)
        if prov["request_id"] != request_id:
            raise DeskError(
                "page_not_from_this_order",
                f"声称受理号 {request_id}，但该页真实归属受理号 {prov['request_id']}"
                "（同色不等于同单，禁止换页替结）")
        if not self.plant.request_owns_page(tenant, request_id, prov["page_id"]):
            raise DeskError("order_not_owned_by_tenant",
                            f"{tenant} 未在受理号 {request_id} 领出 {prov['page_id']}")
        submission_id = _new_id("sub")
        with self.conn:
            self.conn.execute(
                "INSERT INTO submissions(submission_id, tenant, request_id, volume_id,"
                " page_no, page_id, sha, hue_index, machine_id, claimed_ruler_id,"
                " claimed_method_id, state, policy, created_day) VALUES"
                "(?,?,?,?,?,?,?,?,?,?,?, 'open', ?,?)",
                (submission_id, tenant, request_id, volume_id, page_no,
                 prov["page_id"], prov["sha"], hue_index, machine_id,
                 claimed_ruler_id, claimed_method_id, self.policy_name, self.day()))
        return self.submission_view(submission_id)

    def take_reading(self, submission_id, shot=0, is_shift_sample=False):
        """当班实测：机位当天须有本户预约，且经办供应商的当前标尺资格有效。"""
        sub = self._submission(submission_id)
        m = self._machine(sub["machine_id"])
        self._require_slot(m["machine_id"], sub["tenant"])
        self._require_qualified(m["machine_id"], m["current_ruler_id"],
                                m["current_method_id"])
        scale = self._scale(m["current_ruler_id"], m["current_method_id"])
        lab = scale.reading(sub["hue_index"], shot=shot)
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO readings(submission_id, machine_id, ruler_id, method_id,"
                " hue_index, lab, shot, is_shift_sample, day) VALUES(?,?,?,?,?,?,?,?,?)",
                (submission_id, m["machine_id"], m["current_ruler_id"],
                 m["current_method_id"], sub["hue_index"], json.dumps(lab), shot,
                 1 if is_shift_sample else 0, self.day()))
            rid = cur.lastrowid
        return {"reading_id": rid, "submission_id": submission_id,
                "machine_id": m["machine_id"], "ruler_id": m["current_ruler_id"],
                "method_id": m["current_method_id"], "lab": lab,
                "is_shift_sample": is_shift_sample, "day": self.day()}

    # ----------------------------------------------------------- 复验
    def recheck(self, submission_id):
        """按选定证据策略复核历史色差，输出足以人工复核的完整材料。"""
        sub = self._submission(submission_id)
        m = self._machine(sub["machine_id"])
        current_scale = self._scale(m["current_ruler_id"], m["current_method_id"])
        current_reading_row = self.conn.execute(
            "SELECT * FROM readings WHERE submission_id=? ORDER BY id DESC LIMIT 1",
            (submission_id,)).fetchone()

        legacy_scale = self._safe_scale(sub["claimed_ruler_id"],
                                        sub["claimed_method_id"])
        bridges = self._bridges(sub["claimed_ruler_id"], m["current_ruler_id"])
        legacy_snapshot = None
        if self.legacy is not None:
            try:
                legacy_snapshot = self.legacy.get_snapshot(
                    sub["tenant"], sub["page_id"], sub["claimed_ruler_id"],
                    sub["claimed_method_id"])
            except Exception:
                legacy_snapshot = None
        shift_row = self.conn.execute(
            "SELECT * FROM readings WHERE submission_id=? AND is_shift_sample=1"
            " ORDER BY id DESC LIMIT 1", (submission_id,)).fetchone()
        shift_sample = None
        if shift_row is not None:
            shift_sample = {"machine_id": shift_row["machine_id"],
                            "ruler_id": shift_row["ruler_id"],
                            "lab": json.loads(shift_row["lab"])}

        # 未抢到当班实测（如当日唯一 slot 已被别户占用）：无当前读数可对标，
        # 直接出“带缺证待续”结论，不替任何一方结案。
        if current_reading_row is None:
            from evidence_policy import AdmissionVerdict, EvidenceItem
            verdict = AdmissionVerdict(
                admissible=False, held=True, reference_lab=None,
                reference_kind="no_current_reading",
                ruler_path=[m["current_ruler_id"]],
                evidence=[EvidenceItem(
                    "missing",
                    f"机位 {m['machine_id']} 当班无本户实测（当日唯一 slot 未取得），"
                    "缺当前标尺读数，无法复核色差")])
            current_reading = None
        else:
            current_reading = json.loads(current_reading_row["lab"])
            ctx = {
                "current_scale": current_scale,
                "current_reading": current_reading,
                "legacy_scale": legacy_scale,
                "bridges": bridges,
                "hue_index": sub["hue_index"],
                "legacy_snapshot": legacy_snapshot,
                "shift_sample": shift_sample,
                "shift_range": (m["shift_lo"], m["shift_hi"]),
            }
            verdict = get_policy(self.policy_name).adjudicate(ctx)

        delta = None
        within = None
        if verdict.admissible and verdict.reference_lab is not None:
            delta = delta_e(current_reading, verdict.reference_lab)
            within = delta <= current_scale.tolerance

        with self.conn:
            self.conn.execute("DELETE FROM evidence_rows WHERE submission_id=?",
                              (submission_id,))
            for e in verdict.evidence:
                self.conn.execute(
                    "INSERT INTO evidence_rows(submission_id, kind, detail, payload)"
                    " VALUES(?,?,?,?)",
                    (submission_id, e.kind, e.detail, json.dumps(e.payload)))
            self.conn.execute(
                "INSERT INTO rechecks(submission_id, admissible, held, delta_e,"
                " within_tolerance, reference_kind, ruler_path, day) VALUES"
                "(?,?,?,?,?,?,?,?)",
                (submission_id, 1 if verdict.admissible else 0,
                 1 if verdict.held else 0, delta,
                 None if within is None else (1 if within else 0),
                 verdict.reference_kind, json.dumps(verdict.ruler_path), self.day()))
            new_state = "admitted" if verdict.admissible else "held"
            self.conn.execute(
                "UPDATE submissions SET state=?, reference_kind=? WHERE submission_id=?",
                (new_state, verdict.reference_kind, submission_id))

        return self.recheck_report(submission_id)

    def _safe_scale(self, ruler_id, method_id):
        try:
            return self._scale(ruler_id, method_id)
        except DeskError:
            return None

    # ----------------------------------------------------------- 视图 / 审计
    def _submission(self, submission_id):
        sub = self.conn.execute(
            "SELECT * FROM submissions WHERE submission_id=?",
            (submission_id,)).fetchone()
        if sub is None:
            raise DeskError("unknown_submission", submission_id)
        return sub

    def submission_view(self, submission_id):
        sub = self._submission(submission_id)
        return {
            "submission_id": sub["submission_id"], "tenant": sub["tenant"],
            "request_id": sub["request_id"], "volume_id": sub["volume_id"],
            "page_no": sub["page_no"], "page_id": sub["page_id"], "sha": sub["sha"],
            "hue_index": sub["hue_index"], "machine_id": sub["machine_id"],
            "claimed_ruler_id": sub["claimed_ruler_id"],
            "claimed_method_id": sub["claimed_method_id"],
            "state": sub["state"], "policy": sub["policy"],
            "reference_kind": sub["reference_kind"], "created_day": sub["created_day"],
        }

    def recheck_report(self, submission_id):
        """给复验者的材料：真实受理号/实领编号、批准量测法、标尺链、色差、证据。"""
        sub = self._submission(submission_id)
        rc = self.conn.execute(
            "SELECT * FROM rechecks WHERE submission_id=? ORDER BY id DESC LIMIT 1",
            (submission_id,)).fetchone()
        evidence = [dict(kind=r["kind"], detail=r["detail"],
                         **json.loads(r["payload"]))
                    for r in self.conn.execute(
                        "SELECT * FROM evidence_rows WHERE submission_id=? ORDER BY id",
                        (submission_id,))]
        readings = [{"machine_id": r["machine_id"], "ruler_id": r["ruler_id"],
                     "method_id": r["method_id"], "lab": json.loads(r["lab"]),
                     "is_shift_sample": bool(r["is_shift_sample"]), "day": r["day"]}
                    for r in self.conn.execute(
                        "SELECT * FROM readings WHERE submission_id=? ORDER BY id",
                        (submission_id,))]
        machines_used = sorted({r["machine_id"] for r in self.conn.execute(
            "SELECT DISTINCT machine_id FROM readings WHERE submission_id=?",
            (submission_id,))})
        report = {
            "submission_id": submission_id,
            "state": sub["state"],
            "tenant": sub["tenant"],
            "request_id": sub["request_id"],          # 受理号（预约号）
            "page_id": sub["page_id"],                # 实领编号
            "sha": sub["sha"],
            "hue_index": sub["hue_index"],
            "approval_method": {"ruler_id": sub["claimed_ruler_id"],
                                "method_id": sub["claimed_method_id"]},
            "current_machine": sub["machine_id"],
            "machines_used": machines_used,           # 实际用过的机位
            "readings": readings,
            "evidence": evidence,
        }
        if rc is not None:
            report.update({
                "admissible": bool(rc["admissible"]),
                "held": bool(rc["held"]),
                "delta_e": rc["delta_e"],
                "within_tolerance": None
                if rc["within_tolerance"] is None else bool(rc["within_tolerance"]),
                "reference_kind": rc["reference_kind"],
                "ruler_path": json.loads(rc["ruler_path"]),
            })
        return report

    def audit_trail(self, tenant=None):
        """回查受理号与实际用过的机位（管理员 / 本户审计）。"""
        q = ("SELECT s.submission_id, s.tenant, s.request_id, s.page_id, s.machine_id,"
             " s.state, GROUP_CONCAT(DISTINCT r.machine_id) AS used "
             "FROM submissions s LEFT JOIN readings r ON r.submission_id=s.submission_id")
        args = ()
        if tenant is not None:
            q += " WHERE s.tenant=?"
            args = (tenant,)
        q += " GROUP BY s.submission_id ORDER BY s.submission_id"
        out = []
        for row in self.conn.execute(q, args):
            out.append({
                "submission_id": row["submission_id"], "tenant": row["tenant"],
                "request_id": row["request_id"], "page_id": row["page_id"],
                "booked_machine": row["machine_id"], "state": row["state"],
                "machines_used": sorted(filter(None, (row["used"] or "").split(","))),
            })
        return out


class ResponseDesk:
    """答复台：独立掌管供应商厂区、测色设备、标尺资格与实际签结。"""

    def __init__(self, desk_or_path):
        if isinstance(desk_or_path, InspectionDesk):
            self.db = desk_or_path.db
            self.desk = desk_or_path
        else:
            self.db = _DeskDB(desk_or_path)
            self.desk = None
        self.conn = self.db.conn

    # ----------------------------------------------------------- 供应商 / 厂区
    def register_supplier(self, supplier_id, plant_site):
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO suppliers(supplier_id, plant_site, active)"
                " VALUES(?,?,1)", (supplier_id, plant_site))
        return {"supplier_id": supplier_id, "plant_site": plant_site}

    def grant_ruler(self, supplier_id, ruler_id, method_id, note=""):
        self._supplier(supplier_id)
        with self.conn:
            self.conn.execute(
                "INSERT INTO ruler_qualifications(supplier_id, ruler_id, method_id,"
                " status, note) VALUES(?,?,?, 'active', ?) ON CONFLICT(supplier_id,"
                " ruler_id, method_id) DO UPDATE SET status='active',"
                " revoked_at=NULL, note=excluded.note",
                (supplier_id, ruler_id, method_id, note))
        return self.allowed_scope(supplier_id)

    def revoke_ruler(self, supplier_id, ruler_id, method_id, note="停用经办资格"):
        cur = self.conn.execute(
            "UPDATE ruler_qualifications SET status='revoked', revoked_at=?,"
            " note=? WHERE supplier_id=? AND ruler_id=? AND method_id=?",
            (self.db.day(), note, supplier_id, ruler_id, method_id))
        if cur.rowcount == 0:
            raise DeskError("unknown_qualification",
                            f"{supplier_id} {ruler_id}/{method_id}")
        self.conn.commit()
        return self.allowed_scope(supplier_id)

    def _supplier(self, supplier_id):
        s = self.conn.execute(
            "SELECT * FROM suppliers WHERE supplier_id=?", (supplier_id,)).fetchone()
        if s is None:
            raise DeskError("unknown_supplier", supplier_id)
        return s

    def allowed_scope(self, supplier_id):
        """该供应商当前可办的范围：厂区、机位、仍有效的标尺/量测法。"""
        s = self._supplier(supplier_id)
        qual = [dict(r) for r in self.conn.execute(
            "SELECT ruler_id, method_id, status FROM ruler_qualifications"
            " WHERE supplier_id=? ORDER BY ruler_id, method_id", (supplier_id,))]
        active = [q for q in qual if q["status"] == "active"]
        machines = [dict(r) for r in self.conn.execute(
            "SELECT machine_id, plant_site, current_ruler_id, current_method_id"
            " FROM machines WHERE supplier_id=? ORDER BY machine_id", (supplier_id,))]
        return {
            "supplier_id": supplier_id, "plant_site": s["plant_site"],
            "active": bool(s["active"]),
            "active_rulers": [f"{q['ruler_id']}/{q['method_id']}" for q in active],
            "revoked_rulers": [f"{q['ruler_id']}/{q['method_id']}"
                               for q in qual if q["status"] != "active"],
            "machines": machines,
            "can_measure": len(active) > 0 and bool(s["active"]),
        }

    # ----------------------------------------------------------- 测色设备（机位）
    def register_machine(self, machine_id, plant_site, supplier_id, ruler_id, method_id,
                         shift_range=None):
        s = self._supplier(supplier_id)
        if s["plant_site"] != plant_site:
            raise DeskError("site_mismatch",
                            f"供应商 {supplier_id} 厂区 {s['plant_site']} != {plant_site}")
        q = self.conn.execute(
            "SELECT status FROM ruler_qualifications WHERE supplier_id=? AND ruler_id=?"
            " AND method_id=?", (supplier_id, ruler_id, method_id)).fetchone()
        if q is None or q["status"] != "active":
            raise DeskError("ruler_qualification_revoked",
                            f"装机时供应商无 {ruler_id}/{method_id} 有效资格")
        lo, hi = (None, None) if shift_range is None else shift_range
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO machines(machine_id, plant_site, supplier_id,"
                " current_ruler_id, current_method_id, shift_lo, shift_hi)"
                " VALUES(?,?,?,?,?,?,?)",
                (machine_id, plant_site, supplier_id, ruler_id, method_id, lo, hi))
            self.conn.execute(
                "INSERT INTO machine_ruler_history(machine_id, ruler_id, method_id,"
                " switched_day) VALUES(?,?,?,?)",
                (machine_id, ruler_id, method_id, self.db.day()))
        return {"machine_id": machine_id, "plant_site": plant_site,
                "ruler_id": ruler_id, "method_id": method_id,
                "shift_range": None if lo is None else [lo, hi]}

    def switch_ruler(self, machine_id, ruler_id, method_id, shift_range=None):
        """当班换基准料：更新机位当前标尺并留痕（历史读数仍挂旧标尺，不被改写）。

        shift_range 给出新测法当班认可的色位区间；区间外即便重新采样也不被认可。
        """
        m = self.conn.execute(
            "SELECT * FROM machines WHERE machine_id=?", (machine_id,)).fetchone()
        if m is None:
            raise DeskError("unknown_machine", machine_id)
        q = self.conn.execute(
            "SELECT status FROM ruler_qualifications WHERE supplier_id=? AND ruler_id=?"
            " AND method_id=?", (m["supplier_id"], ruler_id, method_id)).fetchone()
        if q is None or q["status"] != "active":
            raise DeskError("ruler_qualification_revoked",
                            f"供应商 {m['supplier_id']} 无 {ruler_id}/{method_id} 有效资格")
        lo, hi = (None, None) if shift_range is None else shift_range
        with self.conn:
            self.conn.execute(
                "UPDATE machines SET current_ruler_id=?, current_method_id=?,"
                " shift_lo=?, shift_hi=? WHERE machine_id=?",
                (ruler_id, method_id, lo, hi, machine_id))
            self.conn.execute(
                "INSERT INTO machine_ruler_history(machine_id, ruler_id, method_id,"
                " switched_day) VALUES(?,?,?,?)",
                (machine_id, ruler_id, method_id, self.db.day()))
        return {"machine_id": machine_id, "ruler_id": ruler_id,
                "method_id": method_id, "day": self.db.day(),
                "shift_range": None if lo is None else [lo, hi]}

    def ruler_history(self, machine_id):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM machine_ruler_history WHERE machine_id=? ORDER BY id",
            (machine_id,))]

    # ----------------------------------------------------------- 实际签结
    def _submission_row(self, submission_id):
        sub = self.conn.execute(
            "SELECT * FROM submissions WHERE submission_id=?",
            (submission_id,)).fetchone()
        if sub is None:
            raise DeskError("unknown_submission", submission_id)
        return sub

    def signoff(self, submission_id, supplier_id, note=""):
        sub = self._submission_row(submission_id)
        if sub["state"] != "admitted":
            raise DeskError("not_admissible",
                            f"送验 {submission_id} 状态 {sub['state']}，"
                            "缺证待续或未复验者不得签结")
        s = self._supplier(supplier_id)
        m = self.conn.execute(
            "SELECT * FROM machines WHERE machine_id=?",
            (sub["machine_id"],)).fetchone()
        if m["supplier_id"] != supplier_id:
            raise DeskError("supplier_mismatch",
                            f"机位 {m['machine_id']} 不属 {supplier_id}")
        if m["plant_site"] != s["plant_site"]:
            raise DeskError("site_mismatch", "供应商厂区与机位厂区不一致")
        q = self.conn.execute(
            "SELECT * FROM ruler_qualifications WHERE supplier_id=? AND ruler_id=?"
            " AND method_id=?",
            (supplier_id, m["current_ruler_id"], m["current_method_id"])).fetchone()
        if q is None or q["status"] != "active":
            raise DeskError("ruler_qualification_revoked",
                            f"签结前 {supplier_id} 的标尺资格已停用")
        rc = self.conn.execute(
            "SELECT * FROM rechecks WHERE submission_id=? ORDER BY id DESC LIMIT 1",
            (submission_id,)).fetchone()
        if rc is None or not rc["admissible"] or not rc["within_tolerance"]:
            raise DeskError("out_of_tolerance", "复验色差超差或证据不足，不得签结")
        if self.conn.execute(
                "SELECT 1 FROM signoffs WHERE submission_id=?",
                (submission_id,)).fetchone() is not None:
            raise DeskError("already_signed_off", submission_id)
        with self.conn:
            self.conn.execute(
                "INSERT INTO signoffs(submission_id, supplier_id, machine_id, ruler_id,"
                " method_id, delta_e, signed_day, note) VALUES(?,?,?,?,?,?,?,?)",
                (submission_id, supplier_id, m["machine_id"], m["current_ruler_id"],
                 m["current_method_id"], rc["delta_e"], self.db.day(), note))
            self.conn.execute(
                "UPDATE submissions SET state='signed_off' WHERE submission_id=?",
                (submission_id,))
        return {"submission_id": submission_id, "signed": True,
                "supplier_id": supplier_id, "machine_id": m["machine_id"],
                "ruler_id": m["current_ruler_id"], "method_id": m["current_method_id"],
                "delta_e": rc["delta_e"], "day": self.db.day()}

    def signoff_records(self):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM signoffs ORDER BY id")]
