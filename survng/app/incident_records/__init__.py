"""Incident records and the daily review page (clean-slate incident design).

Records are built from what the shadow run already produces (stretches,
incidents, pictures, sounds, gaps, spot events), never by a second rule
engine. They live in their own ``incident-records.sqlite3`` file, behind
``incident_records.enabled`` (which requires ``shadow_run.enabled``).
"""
