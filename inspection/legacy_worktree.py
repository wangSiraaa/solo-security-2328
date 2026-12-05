"""给色样库另挂的旧工作树：历史读数快照库（只读附件）。

对应任务里的“甲保有一张旧读数快照”。旧工作树与当前送验台是两个库：

* 它保存 **某页在某台机器、某个旧基准料（标尺）、某种量测法下的历史读数**，
  以及当时绑定的预约号 / 实领编号——快照与库房真实归属一一对应。
* 它只提供“复核历史色差”的材料；快照里的旧标尺若没有当前桥接证明，
  送验台不得拿它的读数直接替当前基准料下的送验结案。
* 附件库不知道别家租户：快照按租户隔离挂接，跨户查不到彼此的旧读数。
"""

from __future__ import annotations

import sqlite3


class LegacyError(Exception):
    def __init__(self, code, message=""):
        self.code = code
        self.message = message or code
        super().__init__(f"{code}: {self.message}")


class LegacyWorktree:
    """独立 SQLite 文件（或内存库）承载的历史快照，逻辑上“挂”在色样库旁。"""

    def __init__(self, db_path=":memory:"):
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS legacy_readings(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant TEXT NOT NULL,
                request_id TEXT NOT NULL,      -- 当时的预约号（受理号）
                page_id TEXT NOT NULL,         -- 当时的实领编号
                sha TEXT NOT NULL,
                machine_id TEXT NOT NULL,
                ruler_id TEXT NOT NULL,
                method_id TEXT NOT NULL,
                hue_index INTEGER NOT NULL,
                lab TEXT NOT NULL,             -- JSON 读数快照
                taken_at INTEGER NOT NULL,
                UNIQUE(tenant, page_id, ruler_id, method_id)
            );
            """
        )
        self.conn.commit()

    def attach_snapshot(self, tenant, request_id, page_id, sha, machine_id,
                        ruler_id, method_id, hue_index, lab, taken_at):
        """挂入一张旧读数快照（通常是换基准料之前的当班采样）。"""
        import json
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO legacy_readings(tenant, request_id, page_id,"
                " sha, machine_id, ruler_id, method_id, hue_index, lab, taken_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (tenant, request_id, page_id, sha, machine_id, ruler_id, method_id,
                 hue_index, json.dumps(lab), taken_at))
        return self.snapshot_id(tenant, page_id, ruler_id, method_id)

    def snapshot_id(self, tenant, page_id, ruler_id, method_id):
        row = self.conn.execute(
            "SELECT id FROM legacy_readings WHERE tenant=? AND page_id=? AND ruler_id=?"
            " AND method_id=?", (tenant, page_id, ruler_id, method_id)).fetchone()
        return row["id"] if row else None

    def get_snapshot(self, tenant, page_id, ruler_id, method_id):
        """按本户实领编号取旧快照；别家或不存在一律报 unknown_legacy_snapshot。"""
        import json
        row = self.conn.execute(
            "SELECT * FROM legacy_readings WHERE tenant=? AND page_id=? AND ruler_id=?"
            " AND method_id=?", (tenant, page_id, ruler_id, method_id)).fetchone()
        if row is None:
            raise LegacyError("unknown_legacy_snapshot",
                              f"{tenant}/{page_id}/{ruler_id}/{method_id}")
        out = dict(row)
        out["lab"] = json.loads(out["lab"])
        return out

    def snapshots_for_page(self, tenant, page_id):
        """本户某实领编号挂过的全部历史标尺读数（复验材料清单）。"""
        import json
        rows = self.conn.execute(
            "SELECT * FROM legacy_readings WHERE tenant=? AND page_id=? ORDER BY id",
            (tenant, page_id)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["lab"] = json.loads(d["lab"])
            out.append(d)
        return out

    def tenant_can_see(self, tenant):
        """管理核对：附件库不会把别户快照泄漏给本户。"""
        return [dict(r) for r in self.conn.execute(
            "SELECT DISTINCT page_id, ruler_id, method_id FROM legacy_readings"
            " WHERE tenant=? ORDER BY id", (tenant,))]
