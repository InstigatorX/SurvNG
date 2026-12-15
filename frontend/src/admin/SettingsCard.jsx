import React from "react";

/**
 * One Admin settings card: an icon, a title and, on the right, the card's status
 * or main switch (`aside`). settings-system.css gives every card the same frame.
 */
export function SettingsCard({ icon: Icon, title, aside = null, className = "", children, ...rest }) {
  return (
    <section className={className ? `settings-card ${className}` : "settings-card"} {...rest}>
      <header className="detection-settings-card-head">
        {Icon ? <div className="detection-settings-card-icon" aria-hidden="true"><Icon size={18} /></div> : null}
        <div><h3>{title}</h3></div>
        {aside}
      </header>
      {children}
    </section>
  );
}

/** A small heading that starts a group of fields inside a card. */
export function SettingsGroupTitle({ children }) {
  return <h4 className="settings-group-title settings-span-all">{children}</h4>;
}
