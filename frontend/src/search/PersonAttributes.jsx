// Person attribute filters and result chips, shared by Smart Search and the
// Incidents filter pane so both look and behave the same. Groups come from
// semanticAttributeGroups(status); keys are calibrated attribute keys.

function attributeLabel(labels, key) {
  return labels?.get?.(key) || String(key).replaceAll("_", " ");
}

// Selected keys the server does not offer right now stay listed so they can
// be cleared, the way the Incidents pane keeps a camera chosen on another day.
export function personAttributeGroupsWithSelection(groups, selected, labels = null) {
  const offered = new Set((groups || []).flatMap((group) => group.attributes.map((item) => item.key)));
  const missing = (selected || []).filter((key) => !offered.has(key));
  if (!missing.length) return groups || [];
  return [...(groups || []), {
    key: "unavailable",
    label: "Not offered now",
    attributes: missing.map((key) => ({ key, label: attributeLabel(labels, key) })),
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

// The chip keys for a match, in display order: the attributes being filtered
// on first (so a clipped row still shows them), then the rest. ``offered`` (a
// Set or Map of keys) hides tags from an earlier calibration.
export function personAttributeChipKeys(attributes, { offered = null, first = [] } = {}) {
  const keys = Object.keys(attributes || {}).filter((key) => !offered || offered.has(key));
  const leading = first.filter((key) => keys.includes(key));
  return [...leading, ...keys.filter((key) => !leading.includes(key))];
}

export function personAttributeChipText(keys, labels) {
  return keys.map((key) => attributeLabel(labels, key)).join(", ");
}

// Chips for the calibrated attributes a match carries. The "card" variant is
// a list under a result; the "hud" variant sits on a picture inside a button,
// so it is plain inline text hidden from assistive technology (the button's
// own label names the attributes instead) with the full list as a tooltip.
export function PersonAttributeChips({ attributes, labels, offered = null, first = [], variant = "card" }) {
  const keys = personAttributeChipKeys(attributes, { offered, first });
  if (!keys.length) return null;
  if (variant === "hud") {
    return <span className="person-attribute-chips hud" aria-hidden="true" title={personAttributeChipText(keys, labels)}>
      {keys.map((key) => <span key={key}>{attributeLabel(labels, key)}</span>)}
    </span>;
  }
  return <ul className={`person-attribute-chips ${variant}`} aria-label="Person attributes">
    {keys.map((key) => <li key={key}>{attributeLabel(labels, key)}</li>)}
  </ul>;
}
