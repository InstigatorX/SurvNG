"""Administrator-defined priority rules evaluated alongside incident evidence."""
from __future__ import annotations


class EventStorePriorityRuleMixin:
    def _init_incident_priority_rules(self):
        with self._connect() as conn:
            conn.executescript("""
                create table if not exists incident_priority_rules (
                    id integer primary key autoincrement,
                    label text not null,
                    priority text not null check(priority in ('low', 'normal', 'high'))
                );
                create table if not exists incident_priority_targets (
                    rule_id integer not null references incident_priority_rules(id) on delete cascade,
                    camera_id text not null,
                    zone text not null,
                    primary key(rule_id, camera_id, zone)
                );
                create index if not exists incident_priority_target_lookup
                    on incident_priority_targets(camera_id, zone, rule_id);
            """)

    def list_incident_priority_rules(self):
        with self._connect() as conn:
            rows = conn.execute("""
                select r.id, r.label, r.priority, t.camera_id, t.zone
                from incident_priority_rules r join incident_priority_targets t on t.rule_id = r.id
                order by r.id, t.camera_id, t.zone
            """).fetchall()
        rules = {}
        for row in rows:
            rule = rules.setdefault(row["id"], {"id": row["id"], "label": row["label"],
                                                "priority": row["priority"], "targets": []})
            rule["targets"].append({"camera_id": row["camera_id"], "zone": row["zone"]})
        return list(rules.values())

    def save_incident_priority_rule(self, rule, rule_id=None):
        with self._lock, self._connect() as conn:
            if rule_id is None:
                rule_id = conn.execute(
                    "insert into incident_priority_rules(label, priority) values (?, ?)",
                    (rule["label"], rule["priority"]),
                ).lastrowid
            else:
                changed = conn.execute(
                    "update incident_priority_rules set label = ?, priority = ? where id = ?",
                    (rule["label"], rule["priority"], rule_id),
                )
                if not changed.rowcount:
                    return None
                conn.execute("delete from incident_priority_targets where rule_id = ?", (rule_id,))
            conn.executemany(
                "insert into incident_priority_targets(rule_id, camera_id, zone) values (?, ?, ?)",
                [(rule_id, target["camera_id"], target["zone"]) for target in rule["targets"]],
            )
        return {**rule, "id": rule_id}

    def delete_incident_priority_rule(self, rule_id):
        with self._lock, self._connect() as conn:
            return conn.execute("delete from incident_priority_rules where id = ?", (rule_id,)).rowcount > 0
