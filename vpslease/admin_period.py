"""Monthly activity and estimates derived from the recorded lease lifecycle."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from .common import instant, stamp
from .traffic import PACIFIC, billing_month


LEASE_OVERLAP = """
    AND COALESCE((SELECT h.observed FROM lease_history h WHERE h.owner=leases.owner
                  AND h.lease=leases.id AND h.revision=1), leases.updated) < ?
    AND (leases.phase!='deleted' OR leases.updated>=?)
"""


def month_window(now, month):
    current = billing_month(now)
    month = billing_month(now, month)
    if month > current:
        raise ValueError("Use the current or a past month")
    start = datetime.fromisoformat(month + "-01").replace(tzinfo=PACIFIC)
    end = (start + timedelta(days=32)).replace(day=1)
    return month, start, min(end, now.astimezone(PACIFIC))


def activity(db, owners, start, end):
    scope = ",".join("?" for _ in owners)
    rows = db.execute(f"""
        SELECT h.owner, h.lease, h.phase, MIN(h.observed) AS observed,
               json_extract(l.request,'$.comment') AS comment, json_extract(l.spec,'$.zone') AS zone
        FROM lease_history h JOIN leases l ON l.owner=h.owner AND l.id=h.lease
        WHERE h.owner IN ({scope}) AND l.request IS NOT NULL
              AND h.phase IN ('requested','resource_ready','preempted','failed','deleted')
        GROUP BY h.owner, h.lease, h.phase
        HAVING MIN(h.observed)>=? AND MIN(h.observed)<?
        ORDER BY observed DESC, h.owner, h.lease, h.phase
    """, (*owners, stamp(start), stamp(end))).fetchall()
    last_day = max(start.date(), (end - timedelta(microseconds=1)).date())
    days = {}
    for offset in range((last_day - start.date()).days + 1):
        day = (start.date() + timedelta(days=offset)).isoformat()
        days[day] = dict(day=day, requested=0, deleted=0)
    totals = dict(requested=0, deleted=0)
    for row in rows:
        phase = row["phase"]
        if phase in totals:
            day = instant(row["observed"]).astimezone(PACIFIC).date().isoformat()
            days[day][phase] += 1
            totals[phase] += 1
    return dict(days=list(days.values()), totals=totals, recent=[dict(row) for row in rows[:7]])


def resource_estimate(db, where, parameters, start, end):
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    rows = db.execute(f"""
        SELECT leases.hourly,leases.phase,leases.updated,d.started,
               (SELECT MIN(h.observed) FROM lease_history h WHERE h.owner=leases.owner
                AND h.lease=leases.id AND h.phase='resource_ready') AS ready
        FROM leases LEFT JOIN operations o ON o.owner=leases.owner AND o.lease=leases.id AND o.action='insert'
        LEFT JOIN dispatches d ON d.request_id=o.request_id
        WHERE {where} AND COALESCE(leases.vm_id,o.target_id) IS NOT NULL
    """, parameters).fetchall()
    total, estimated, leases = Decimal(0), 0, 0
    for row in rows:
        released = instant(row["updated"]) if row["phase"] == "deleted" else end
        stop = min(end, released)
        if stop <= start:
            continue
        observed = row["started"] or row["ready"]
        if not observed:
            leases += 1
            continue
        begin = max(start, instant(observed))
        if begin >= stop:
            continue
        leases += 1
        if row["hourly"] is None:
            continue
        rate = Decimal(row["hourly"])
        if rate.is_finite() and rate >= 0:
            seconds = Decimal(str((stop - begin).total_seconds()))
            total += rate * seconds / 3600
            estimated += 1
    return dict(usd=format(total, ".6f") if estimated or not leases else None,
                estimated=estimated, leases=leases)
