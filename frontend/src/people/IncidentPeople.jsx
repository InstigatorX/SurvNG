import React, { useEffect, useId, useState } from "react";
import { UserCheck, UserRound } from "lucide-react";
import { appUrl, fetch } from "../shared/api.js";

// Faces captured in an incident's events, grouped by person (face capture).
// Admin-only data: for anyone else the API refuses and nothing is shown.

function faceUrl(faceId) {
  return appUrl(`/api/face-captures/${faceId}/image`);
}

const MAX_EVENT_IDS = 500; // the API's largest batch

export async function fetchFacesForEvents(eventIds, signal) {
  const ids = [...new Set((eventIds || []).map(Number).filter((id) => Number.isInteger(id) && id > 0))];
  if (!ids.length) return { events: {}, groups: [] };
  // A page of busy incidents can hold more events than one request takes.
  const chunks = [];
  for (let start = 0; start < ids.length; start += MAX_EVENT_IDS) chunks.push(ids.slice(start, start + MAX_EVENT_IDS));
  const parts = await Promise.all(chunks.map(async (chunk) => {
    const response = await fetch(`/api/face-captures/by-events?ids=${chunk.join(",")}`, { signal });
    return response.ok ? response.json() : null; // not an admin, or face capture unavailable
  }));
  if (parts.some((part) => !part)) return null;
  if (parts.length === 1) return parts[0];
  const events = {};
  const groups = new Map();
  for (const part of parts) {
    Object.assign(events, part.events);
    for (const group of part.groups || []) {
      const seen = groups.get(group.id);
      if (!seen || betterCapture(group, seen)) groups.set(group.id, group);
    }
  }
  return { events, groups: [...groups.values()] };
}

/** Named people seen in each incident: { [incidentKey]: ["Name", ...] }. */
export function useIncidentFaceNames(incidents) {
  const [names, setNames] = useState({});
  const key = (incidents || []).map((incident) => `${incident.id}:${(incident.events || []).length}`).join("|");
  useEffect(() => {
    const controller = new AbortController();
    const eventsOf = new Map((incidents || []).map((incident) => [String(incident.id), (incident.events || []).map((event) => Number(event.id))]));
    fetchFacesForEvents([...eventsOf.values()].flat(), controller.signal).then((found) => {
      if (!found) {
        // Not allowed to read the People data (viewer role) or it failed:
        // the names the incidents themselves carry.
        if (controller.signal.aborted) return;
        const next = {};
        for (const incident of incidents || []) {
          const people = [...new Set((incident.identities || []).map((item) => item?.name).filter(Boolean))];
          if (people.length) next[String(incident.id)] = people;
        }
        setNames(next);
        return;
      }
      const personOf = new Map(found.groups.filter((group) => group.person_name && !group.ignored).map((group) => [group.id, group.person_name]));
      const next = {};
      for (const [incidentId, eventIds] of eventsOf) {
        const people = new Set();
        for (const eventId of eventIds) for (const groupId of found.events[String(eventId)] || []) {
          if (personOf.has(groupId)) people.add(personOf.get(groupId));
        }
        if (people.size) next[incidentId] = [...people];
      }
      setNames(next);
    }).catch(() => {});
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  return names;
}

export function FaceNameChips({ names }) {
  if (!names?.length) return null;
  return <span className="incident-face-names" aria-label="People seen">
    {names.map((name) => <span key={name} className="incident-face-name"><UserCheck size={12} />{name}</span>)}
  </span>;
}

async function fetchFacesForIncident(incidentId, signal) {
  const response = await fetch(`/api/face-captures/by-incident/${encodeURIComponent(incidentId)}`, { signal });
  if (!response.ok) return null;
  return response.json();
}

/** object id -> names of the people its faces were bound to ([] = seen, not named). */
export function objectNames(found) {
  const named = new Map((found?.groups || []).filter((group) => !group.ignored).map((group) => [group.id, group.person_name]));
  const result = {};
  for (const [objectId, groupIds] of Object.entries(found?.objects || {})) {
    const live = groupIds.filter((id) => named.has(id));
    if (!live.length) continue;
    result[objectId] = [...new Set(live.map((id) => named.get(id)).filter(Boolean))];
  }
  return result;
}

function betterCapture(group, previous) {
  const quality = group.incident_face_quality ?? 0;
  const previousQuality = previous.incident_face_quality ?? 0;
  return quality > previousQuality || (quality === previousQuality &&
    (group.incident_faces?.[0] ?? Infinity) < (previous.incident_faces?.[0] ?? Infinity));
}

function PersonRow({ group, day }) {
  const popupId = useId();
  const image = group.incident_faces?.[0];
  const filters = new URLSearchParams({ person_id: group.person_id });
  if (day) filters.set("day", day);
  return <li>
    <button type="button" className="incident-person-button" popoverTarget={popupId}>
      {image ? <img src={faceUrl(image)} alt="" loading="lazy" /> : <UserRound size={24} aria-hidden="true" />}
      <span>{group.person_name}</span>
    </button>
    <nav id={popupId} popover="auto" className="incident-person-actions" aria-label={`Actions for ${group.person_name}`}>
      <a href={appUrl(`/incidents?${filters}`)}>Find more incidents</a>
      <a href={appUrl("/people")}>Open People page</a>
    </nav>
  </li>;
}

export function IncidentPeople({ incidentId, day, revision, eventIds, onNames, onObjects }) {
  const [people, setPeople] = useState([]);
  const idsKey = incidentId ? "" : (eventIds || []).join(",");
  useEffect(() => {
    const controller = new AbortController();
    const request = incidentId ? fetchFacesForIncident(incidentId, controller.signal)
      : fetchFacesForEvents(idsKey.split(","), controller.signal);
    request.catch(() => null).then((found) => {
      if (controller.signal.aborted) return;
      const named = new Map();
      for (const group of found?.groups || []) {
        if (group.ignored || !group.person_name || !group.person_id) continue;
        const previous = named.get(group.person_id);
        if (!previous || betterCapture(group, previous)) named.set(group.person_id, group);
      }
      const rows = [...named.values()].sort((a, b) => a.person_name.localeCompare(b.person_name));
      setPeople(rows);
      onNames?.(rows.map(group => group.person_name));
      onObjects?.(objectNames(found));
    });
    return () => controller.abort();
  }, [incidentId, revision, idsKey, onNames, onObjects]);

  if (!people.length) return null;
  return <section className="incident-people" aria-label="People in this incident">
    <h2>People</h2>
    <ul>{people.map(group => <PersonRow key={group.person_id} group={group} day={day} />)}</ul>
  </section>;
}
