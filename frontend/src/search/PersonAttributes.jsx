// Person attribute filters and result chips, shared by Smart Search and the
// Incidents filter pane so both look and behave the same. Groups come from
// semanticAttributeGroups(status); keys are calibrated attribute keys.

export const PERSON_ATTRIBUTE_HINT = "Ticks in a group widen; groups narrow";

function attributeLabel(labels, key) {
  return labels?.get?.(key) || String(key).replaceAll("_", " ");
}

// Selected keys the server does not offer right now stay listed so they can
// be cleared, the way the Incidents pane keeps a camera chosen on another day.
export function personAttributeGroupsWithSelection(groups, selected) {
  const offered = new Set((groups || []).flatMap((group) => group.attributes.map((item) => item.key)));
  const missing = (selected || []).filter((key) => !offered.has(key));
  if (!missing.length) return groups || [];
  return [...(groups || []), {
    key: "unavailable",
    label: "Not offered now",
    attributes: missing.map((key) => ({ key, label: attributeLabel(null, key) })),
  }];
}

export function PersonAttributeGroups({ groups, selected, onToggle, disabled = false, idPrefix = "person-attribute" }) {
  return <div className="person-attribute-groups">
    {groups.map((group) => <div key={group.key} className="person-attribute-group" role="group" aria-labelledby={`${idPrefix}-${group.key}`}>
      <span id={`${idPrefix}-${group.key}`}>{group.label}</span>
      {group.attributes.map((item) => <label key={item.key} className="person-attribute-check">
        <input type="checkbox" checked={selected.includes(item.key)} onChange={() => onToggle(item.key)} disabled={disabled} />
        <span>{item.label}</span>
      </label>)}
    </div>)}
  </div>;
}

// Chips for the calibrated attributes a match carries. ``offered`` (a Set or
// Map of keys) hides tags from an earlier calibration; omit it to show all.
export function PersonAttributeChips({ attributes, labels, offered = null, variant = "card" }) {
  const keys = Object.keys(attributes || {}).filter((key) => !offered || offered.has(key));
  if (!keys.length) return null;
  return <ul className={`person-attribute-chips ${variant}`} aria-label="Person attributes">
    {keys.map((key) => <li key={key}>{attributeLabel(labels, key)}</li>)}
  </ul>;
}
