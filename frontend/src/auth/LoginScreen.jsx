import React, { useEffect, useState } from "react";
import { Eye, EyeOff, Lock, ShieldCheck } from "lucide-react";

import { appUrl, fetch } from "../shared/api.js";
import { apiErrorDetail } from "../shared/apiErrors.mjs";

export function LoginScreen({ session, onSignedIn }) {
  const bootstrap = Boolean(session?.bootstrap_required && !session?.user);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [bootstrapToken, setBootstrapToken] = useState("");

  useEffect(() => {
    document.documentElement.dataset.theme = "dark";
    document.title = bootstrap ? "SurvNG · Create administrator" : "SurvNG · Sign in";
  }, [bootstrap]);

  async function submit(event) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const path = bootstrap ? "/api/auth/bootstrap" : "/api/auth/login";
      const response = await fetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: username.trim(),
          password,
          display_name: displayName.trim(),
          bootstrap_token: bootstrap ? bootstrapToken.trim() : "",
        }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        if (response.status === 409 && bootstrap) {
          const sessionResponse = await fetch("/api/auth/session");
          const nextSession = await sessionResponse.json().catch(() => ({}));
          if (sessionResponse.ok && !nextSession.bootstrap_required) {
            onSignedIn(nextSession);
            return;
          }
        }
        throw new Error(apiErrorDetail(payload, "Could not sign in"));
      }
      onSignedIn(payload);
    } catch (caught) {
      setError(caught.message || "Could not sign in");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="login-stage">
      <div className="login-grid" aria-hidden="true" />
      <div className="login-scan" aria-hidden="true" />
      <div className="login-vignette" aria-hidden="true" />
      <main className="login-card">
        <a className="login-brand" href={appUrl("/")}>
          <span className="login-mark"><img src={appUrl("/static/favicon.svg")} alt="" /></span>
          <span>
            <strong>SurvNG</strong>
            <small>Site surveillance</small>
          </span>
        </a>
        <p className="login-kicker">{bootstrap ? "First operator" : "Secure access"}</p>
        <h1>{bootstrap ? "Create the administrator" : "Sign in"}</h1>
        <p className="login-copy">
          {bootstrap
            ? session?.bootstrap_token_required
              ? "This browser did not connect through the server’s own address, 127.0.0.1. Create the first administrator, and paste the setup token from the bootstrap.token file in the server’s recordings folder."
              : "Sign-in is on and this SurvNG host has no users yet. Create an administrator to lock the console to people you trust."
            : "Enter your SurvNG credentials to watch live cameras, review incidents, and manage the site."}
        </p>
        <form className="login-form" onSubmit={submit}>
          {bootstrap ? (
            <label>
              Display name
              <input
                value={displayName}
                onChange={(event) => setDisplayName(event.target.value)}
                autoComplete="name"
                placeholder="Alex"
              />
            </label>
          ) : null}
          {bootstrap && session?.bootstrap_token_required ? (
            <label>
              Setup token
              <input
                value={bootstrapToken}
                onChange={(event) => setBootstrapToken(event.target.value)}
                autoComplete="one-time-code"
                spellCheck="false"
                required
                placeholder="from bootstrap.token on the server"
              />
            </label>
          ) : null}
          <label>
            Username
            <input
              value={username}
              onChange={(event) => setUsername(event.target.value)}
              autoComplete="username"
              autoCapitalize="none"
              spellCheck="false"
              required
              minLength={3}
              placeholder="operator"
            />
          </label>
          <label className="login-password">
            Password
            <span>
              <input
                type={showPassword ? "text" : "password"}
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                autoComplete={bootstrap ? "new-password" : "current-password"}
                required
                minLength={8}
                placeholder="••••••••"
              />
              <button type="button" onClick={() => setShowPassword((current) => !current)} aria-label={showPassword ? "Hide password" : "Show password"}>
                {showPassword ? <EyeOff size={16} /> : <Eye size={16} />}
              </button>
            </span>
          </label>
          {error ? <p className="login-error" role="alert">{error}</p> : null}
          <button className="login-submit" type="submit" disabled={busy || username.trim().length < 3 || password.length < 8}>
            <Lock size={16} />
            {busy ? "Signing in…" : bootstrap ? "Create administrator" : "Continue"}
          </button>
        </form>
        <p className="login-foot">
          <ShieldCheck size={14} />
          {bootstrap
            ? "Passwords are hashed on this server. From any other computer, the first administrator also needs the setup token stored on the server."
            : "Sessions stay on this device. Ask an administrator for an account."}
        </p>
      </main>
    </div>
  );
}
