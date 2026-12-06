import React, { useEffect, useState } from "react";
import { KeyRound, MonitorSmartphone, Network, Plus, RefreshCcw, ShieldCheck, Trash2, Upload } from "lucide-react";

import { fetch } from "../shared/api.js";
import { apiErrorDetail } from "../shared/apiErrors.mjs";
import { SettingsCard, SettingsGroupTitle } from "./SettingsCard.jsx";

function userLabel(user) {
  const display = String(user.display_name || "").trim();
  const username = String(user.username || "").trim();
  if (display && display.toLowerCase() !== username.toLowerCase()) return display;
  return username;
}

function formatTrustedProxies(value) {
  const items = Array.isArray(value) ? value.map((item) => String(item).trim()).filter(Boolean) : [];
  return items.length ? items.join("\n") : "127.0.0.1\n::1";
}

function parseTrustedProxies(text) {
  return [...new Set(
    String(text || "")
      .split(/[\n,]+/)
      .map((item) => item.trim())
      .filter(Boolean),
  )];
}

function formatSessionTime(value) {
  const date = new Date(Number(value) * 1000);
  return Number.isNaN(date.getTime()) ? "Unknown" : date.toLocaleString();
}

function formatSessionDuration(seconds) {
  const total = Math.max(0, Number(seconds) || 0);
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  if (days) return `${days}d ${hours}h`;
  if (hours) return `${hours}h ${minutes}m`;
  return `${minutes}m`;
}

export function AccessSettings({ config, updateConfig, commitImmediateConfig, onOpenApiTokens = null }) {
  const [users, setUsers] = useState(config.web_auth?.users || []);
  const [sessions, setSessions] = useState([]);
  const enabled = Boolean(config.web_auth?.enabled);
  const [passwordEdits, setPasswordEdits] = useState({});
  const [tls, setTls] = useState(null);
  const [draft, setDraft] = useState({ username: "", display_name: "", password: "", role: "viewer" });
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [tlsHostname, setTlsHostname] = useState(config.tls?.hostname || "");
  const [tlsPort, setTlsPort] = useState(config.tls?.port || 0);
  const [proxyText, setProxyText] = useState(() => formatTrustedProxies(config.proxy?.trusted_proxies));
  const [accessSection, setAccessSection] = useState("users");

  async function load() {
    const [usersResponse, tlsResponse, sessionsResponse] = await Promise.all([
      fetch("/api/auth/users"),
      fetch("/api/tls"),
      fetch("/api/auth/sessions"),
    ]);
    const userPayload = await usersResponse.json().catch(() => ({}));
    const tlsPayload = await tlsResponse.json().catch(() => ({}));
    const sessionsPayload = await sessionsResponse.json().catch(() => ({}));
    if (usersResponse.ok) {
      setUsers(userPayload.users || []);
    }
    if (tlsResponse.ok) {
      setTls(tlsPayload);
      setTlsHostname(tlsPayload.hostname || "");
      setTlsPort(tlsPayload.port || 0);
    }
    if (sessionsResponse.ok) setSessions(sessionsPayload.sessions || []);
  }

  useEffect(() => {
    void load();
  }, []);

  function syncUsers(nextUsers) {
    commitImmediateConfig(["web_auth", "users"], nextUsers.map((user) => ({
      ...user,
      password_hash: user.password_hash || "__SURVNG_SECRET_SET__",
    })));
  }

  async function createUser(event) {
    event.preventDefault();
    setBusy("user");
    setError("");
    try {
      const response = await fetch("/api/auth/users", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(draft),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorDetail(payload, "Could not create user"));
      const next = [...users, payload.user];
      setUsers(next);
      syncUsers(next);
      setDraft({ username: "", display_name: "", password: "", role: "viewer" });
    } catch (caught) {
      setError(caught.message);
    } finally {
      setBusy("");
    }
  }

  async function setRole(userId, role) {
    setBusy(userId);
    setError("");
    try {
      const response = await fetch(`/api/auth/users/${encodeURIComponent(userId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ role }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorDetail(payload, "Could not update user"));
      const next = users.map((user) => (user.id === userId ? payload.user : user));
      setUsers(next);
      syncUsers(next);
    } catch (caught) {
      setError(caught.message);
    } finally {
      setBusy("");
    }
  }

  async function changePassword(user) {
    const password = String(passwordEdits[user.id] || "");
    if (password.length < 8) {
      setError("New password must be at least 8 characters.");
      return;
    }
    setBusy(`${user.id}-password`);
    setError("");
    try {
      const response = await fetch(`/api/auth/users/${encodeURIComponent(user.id)}/password`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorDetail(payload, "Could not update password"));
      setPasswordEdits((current) => ({ ...current, [user.id]: "" }));
    } catch (caught) {
      setError(caught.message);
    } finally {
      setBusy("");
    }
  }

  async function removeUser(user) {
    const lastAdmin = user.role === "admin" && users.filter((item) => item.role === "admin").length === 1;
    const confirmed = window.confirm(
      lastAdmin && enabled
        ? "This is the last administrator. Deleting it will turn off sign-in. Continue?"
        : lastAdmin
          ? "Delete the last SurvNG administrator?"
          : "Delete this SurvNG user?",
    );
    if (!confirmed) return;
    setBusy(user.id);
    setError("");
    try {
      const response = await fetch(`/api/auth/users/${encodeURIComponent(user.id)}`, { method: "DELETE" });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorDetail(payload, "Could not delete user"));
      setUsers(payload.users || []);
      syncUsers(payload.users || []);
      if (Boolean(payload.enabled) !== enabled) {
        commitImmediateConfig(["web_auth", "enabled"], Boolean(payload.enabled));
      }
    } catch (caught) {
      setError(caught.message);
    } finally {
      setBusy("");
    }
  }

  async function terminateSession(session) {
    const user = users.find((item) => item.id === session.user_id);
    const name = user ? userLabel(user) : session.user_id;
    if (!window.confirm(`Terminate ${name}'s session from ${session.client_ip || "an unknown address"}?`)) return;
    setBusy(`session-${session.id}`);
    setError("");
    try {
      const response = await fetch(`/api/auth/sessions/${encodeURIComponent(session.id)}`, { method: "DELETE" });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorDetail(payload, "Could not terminate session"));
      setSessions((current) => current.filter((item) => item.id !== session.id));
    } catch (caught) {
      setError(caught.message);
    } finally {
      setBusy("");
    }
  }

  async function saveTls(enabledValue, restart = false) {
    setBusy(restart ? "restart" : "tls");
    setError("");
    try {
      const response = await fetch("/api/tls", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          enabled: enabledValue,
          hostname: tlsHostname,
          port: Number(tlsPort) || 0,
        }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorDetail(payload, "Could not update HTTPS"));
      setTls(payload);
      commitImmediateConfig(["tls"], {
        enabled: payload.enabled,
        hostname: payload.hostname || "",
        port: payload.port || 0,
      });
      if (restart) {
        const applied = await fetch("/api/tls/apply", { method: "POST" });
        const result = await applied.json().catch(() => ({}));
        if (!applied.ok) throw new Error(apiErrorDetail(result, "Could not restart SurvNG"));
      }
    } catch (caught) {
      setError(caught.message);
    } finally {
      setBusy("");
    }
  }

  async function generateCert() {
    setBusy("cert");
    setError("");
    try {
      const response = await fetch("/api/tls/self-signed", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ hostname: tlsHostname }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorDetail(payload, "Could not generate certificate"));
      setTls(payload);
    } catch (caught) {
      setError(caught.message);
    } finally {
      setBusy("");
    }
  }

  async function uploadCert(event) {
    const form = event.currentTarget;
    event.preventDefault();
    const files = new FormData(form);
    const certFile = form.elements.namedItem("certificate");
    const keyFile = form.elements.namedItem("private_key");
    const hasFiles = certFile instanceof HTMLInputElement && keyFile instanceof HTMLInputElement
      && certFile.files?.[0] && keyFile.files?.[0];
    const certPem = String(files.get("certificate_pem") || "").trim();
    const keyPem = String(files.get("private_key_pem") || "").trim();
    setBusy("upload");
    setError("");
    try {
      let response;
      if (hasFiles) {
        const payload = new FormData();
        payload.set("certificate", certFile.files[0]);
        payload.set("private_key", keyFile.files[0]);
        response = await fetch("/api/tls/upload", { method: "POST", body: payload });
      } else if (certPem && keyPem) {
        response = await fetch("/api/tls/certificate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ certificate_pem: certPem, private_key_pem: keyPem }),
        });
      } else {
        throw new Error("Choose a certificate and private key file, or paste both PEM blocks.");
      }
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorDetail(payload, "Could not store certificate"));
      setTls(payload);
      form.reset();
    } catch (caught) {
      setError(caught.message);
    } finally {
      setBusy("");
    }
  }

  async function restartForTls() {
    if (!window.confirm("Restart SurvNG to apply HTTPS? Live view and recording playback will pause briefly.")) return;
    await saveTls(Boolean(tls?.enabled), true);
  }

  return (
    <div className="sub-panel access-settings subsection-workspace">
      <nav className="admin-section-tabs camera-section-tabs detection-subsection-tabs security-subsection-tabs" aria-label="Security settings">
        {[['users', 'Users & sign-in', KeyRound], ['sessions', 'Sessions', MonitorSmartphone], ['https', 'HTTPS certificates', ShieldCheck], ['proxies', 'Trusted proxies', Network]].map(([value, label, Icon]) => (
          <button type="button" key={value} className={accessSection === value ? "active" : ""} aria-pressed={accessSection === value} onClick={() => setAccessSection(value)}><Icon size={15} />{label}</button>
        ))}
        {onOpenApiTokens ? <button type="button" className="security-api-token-link" onClick={onOpenApiTokens}><KeyRound size={15} />API tokens <span aria-hidden="true">↗</span></button> : null}
      </nav>
      <div className="subsection-workspace-content">
      <SettingsCard icon={KeyRound} title="Sign-in" hidden={accessSection !== "users"}>
        <div className="settings-fields">
          <label className="check-field">
            <input
              type="checkbox"
              checked={enabled}
              disabled={Boolean(busy)}
              onChange={(event) => updateConfig(["web_auth", "enabled"], event.target.checked)}
            />
            Require sign-in for the browser console
            <small>If no administrator exists yet, SurvNG asks you to create one after saving. Administrators change settings; viewers watch cameras and review incidents.</small>
          </label>
          <label>Session length (days)
            <input
              type="number"
              min="1"
              max="365"
              step="1"
              value={config.web_auth?.session_days ?? 14}
              onChange={(event) => updateConfig(["web_auth", "session_days"], Number(event.target.value))}
            />
            <small>For new sign-ins. Current sessions keep their expiry unless that user’s password changes.</small>
          </label>
        </div>
        <div className="api-token-list">
          {users.map((user) => (
            <article className="access-user-row" key={user.id}>
              <div>
                <strong>{userLabel(user)}</strong>
                {userLabel(user).toLowerCase() === String(user.username || "").toLowerCase()
                  ? null
                  : <code>{user.username}</code>}
              </div>
              <select
                className="access-role-select"
                value={user.role}
                aria-label={`Role for ${userLabel(user)}`}
                disabled={Boolean(busy)}
                onChange={(event) => void setRole(user.id, event.target.value)}
              >
                <option value="admin">Admin</option>
                <option value="viewer">Viewer</option>
              </select>
              <label className="access-password-field">
                <span className="visually-hidden">New password for {userLabel(user)}</span>
                <input
                  type="password"
                  value={passwordEdits[user.id] || ""}
                  placeholder="New password"
                  minLength={8}
                  autoComplete="new-password"
                  disabled={Boolean(busy)}
                  onChange={(event) => setPasswordEdits((current) => ({ ...current, [user.id]: event.target.value }))}
                />
              </label>
              <button
                type="button"
                onClick={() => void changePassword(user)}
                disabled={Boolean(busy) || String(passwordEdits[user.id] || "").length < 8}
              >
                <KeyRound size={14} /> Set password
              </button>
              <button type="button" className="danger" onClick={() => void removeUser(user)} disabled={Boolean(busy)}>
                <Trash2 size={14} /> Delete
              </button>
            </article>
          ))}
          {!users.length ? <p className="settings-note">No users yet. Add an administrator here, or enable sign-in and save to create one.</p> : null}
        </div>
        <form className="settings-group access-user-create" onSubmit={createUser}>
          <h4 className="settings-group-title">Add user</h4>
          <div className="settings-fields">
            <label>Username<input value={draft.username} onChange={(event) => setDraft((current) => ({ ...current, username: event.target.value }))} placeholder="alex" required minLength={3} /></label>
            <label>Display name<input value={draft.display_name} onChange={(event) => setDraft((current) => ({ ...current, display_name: event.target.value }))} placeholder="Alex" /></label>
            <label>Password<input type="password" value={draft.password} onChange={(event) => setDraft((current) => ({ ...current, password: event.target.value }))} required minLength={8} autoComplete="new-password" /></label>
            <label>Role<select value={draft.role} onChange={(event) => setDraft((current) => ({ ...current, role: event.target.value }))}><option value="admin">Admin</option><option value="viewer">Viewer</option></select></label>
          </div>
          <div className="settings-actions">
            <button type="submit" className="primary" disabled={busy === "user"}>{busy === "user" ? <RefreshCcw className="spin" size={15} /> : <Plus size={15} />} Add user</button>
          </div>
        </form>
      </SettingsCard>

      <SettingsCard
        icon={MonitorSmartphone}
        title="Active sessions"
        hidden={accessSection !== "sessions"}
        aside={<button type="button" onClick={() => void load()} disabled={Boolean(busy)}><RefreshCcw size={15} /> Refresh</button>}
      >
        {sessions.length ? <div className="access-session-list">
          {sessions.map((session) => {
            const user = users.find((item) => item.id === session.user_id);
            const lastSeen = Number(session.last_seen_at) * 1000;
            const active = Number.isFinite(lastSeen) && Date.now() - lastSeen < 2 * 60 * 1000;
            return <article key={session.id}>
              <div>
                <strong>{user ? userLabel(user) : session.user_id}</strong>
                <span>{session.client_ip || "IP unavailable"} · {active ? "Active now" : `Last seen ${formatSessionTime(session.last_seen_at)}`}</span>
                <small>Signed in {formatSessionTime(session.issued_at)} · Logged in {formatSessionDuration(session.duration_seconds)} · Expires {formatSessionTime(session.expires_at)}</small>
              </div>
              <button type="button" onClick={() => void terminateSession(session)} disabled={busy === `session-${session.id}`}><Trash2 size={15} /> {busy === `session-${session.id}` ? "Ending…" : "End session"}</button>
            </article>;
          })}
        </div> : <p className="settings-note">No signed-in browser sessions are active.</p>}
      </SettingsCard>

      <SettingsCard icon={Network} title="Trusted reverse proxies" hidden={accessSection !== "proxies"}>
        <div className="settings-fields">
          <label className="wide-field trusted-proxies-field">Proxy addresses
            <textarea className="trusted-proxies-input" rows={6} value={proxyText} onChange={(event) => { const text = event.target.value; setProxyText(text); updateConfig(["proxy", "trusted_proxies"], parseTrustedProxies(text)); }} spellCheck="false" wrap="off" autoComplete="off" placeholder={"127.0.0.1\n::1"} />
            <small>Only these addresses may set HTTPS and client-IP headers. One IP or CIDR per line. Use 127.0.0.1 when nginx is on this computer; Docker networks often need 172.16.0.0/12. See Help → Reverse proxy.</small>
          </label>
        </div>
      </SettingsCard>

      <SettingsCard
        icon={ShieldCheck}
        title="HTTPS"
        hidden={accessSection !== "https"}
        aside={<span className={`retention-state ${tls?.enabled ? "running" : "idle"}`}>{tls?.enabled ? "Enabled" : "HTTP"}</span>}
      >
        <div className="settings-fields">
          <label className="check-field">
            <input type="checkbox" checked={Boolean(tls?.enabled)} disabled={Boolean(busy)} onChange={(event) => void saveTls(event.target.checked)} />
            Serve SurvNG over HTTPS
          </label>
          <label>Hostname<input value={tlsHostname} onChange={(event) => setTlsHostname(event.target.value)} placeholder="survng.local" /></label>
          <label>TLS port<input type="number" min="0" max="65535" value={tlsPort} onChange={(event) => setTlsPort(Number(event.target.value))} /><small>0 keeps the current listen port.</small></label>
        </div>
        {tls?.certificate_present ? (
          <div className="probe-result ok">
            <strong>{tls.self_signed ? "Self-signed certificate" : "Installed certificate"}</strong>
            <span>{tls.subject || "Certificate on disk"}</span>
            {tls.not_after ? <span>Expires {tls.not_after}</span> : null}
            {tls.fingerprint_sha256 ? <span>SHA-256 {tls.fingerprint_sha256}</span> : null}
            {tls.error ? <span>{tls.error}</span> : null}
          </div>
        ) : <p className="settings-note">No certificate stored yet. Generate a self-signed certificate for LAN use, or upload one from your CA.</p>}
        <div className="settings-actions">
          <button type="button" onClick={() => void saveTls(Boolean(tls?.enabled))} disabled={Boolean(busy) || !tls}>Save HTTPS settings</button>
          <button type="button" onClick={() => void generateCert()} disabled={Boolean(busy)}><KeyRound size={15} /> Generate self-signed</button>
          <button type="button" className="primary" onClick={() => void restartForTls()} disabled={Boolean(busy) || !tls}><ShieldCheck size={15} /> Restart with HTTPS</button>
        </div>
        <form className="settings-group tls-upload-form" onSubmit={uploadCert}>
          <h4 className="settings-group-title">Upload certificate</h4>
          <p className="settings-note">Choose PEM files, or paste the certificate and private key. A full chain is accepted.</p>
          <div className="settings-fields">
            <label>Certificate file<input name="certificate" type="file" accept=".pem,.crt,.cer,.cert,.txt" /></label>
            <label className="wide-field">Certificate PEM<textarea name="certificate_pem" rows={6} spellCheck="false" placeholder="-----BEGIN CERTIFICATE-----" /></label>
            <label>Private key file<input name="private_key" type="file" accept=".pem,.key,.txt" /></label>
            <label className="wide-field">Private key PEM<textarea name="private_key_pem" rows={6} spellCheck="false" placeholder="-----BEGIN PRIVATE KEY-----" /></label>
          </div>
          <div className="settings-actions">
            <button type="submit" className="primary" disabled={busy === "upload"}><Upload size={15} /> {busy === "upload" ? "Storing…" : "Store uploaded certificate"}</button>
          </div>
        </form>
      </SettingsCard>
      {error ? <div className="error-banner">{error}</div> : null}
      </div>
    </div>
  );
}
