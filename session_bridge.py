"""Sessão persistente após F5 compatível com execução local e Streamlit Community Cloud."""
from __future__ import annotations

import streamlit as st

COOKIE = "portfolio_remanejamento_sessao"


def ensure_bridge() -> None:
    """Mantido por compatibilidade de assinatura; usa cookie same-origin sem porta paralela."""
    return None


def _browser_renderer():
    return st.components.v2.component(
        "portfolio_cloud_session_browser_v2",
        html="<span aria-hidden='true'></span>",
        js="""
let _privateSessionToken = null;

export default function({ data, parentElement, setTriggerValue }) {
  let disposed = false;
  const cookieName = data.cookieName || 'portfolio_remanejamento_sessao';
  const maxAge = 300; // 5 minutos
  const isHttps = window.location.protocol === 'https:';
  const secureAttr = isHttps ? '; Secure' : '';

  const setCookie = (val, age) => {
    document.cookie = `${cookieName}=${encodeURIComponent(val)}; Path=/; Max-Age=${age}; SameSite=Strict${secureAttr}`;
  };

  const clearCookie = () => {
    document.cookie = `${cookieName}=; Path=/; Max-Age=0; SameSite=Strict${secureAttr}`;
    document.cookie = `${cookieName}=; Path=/; Max-Age=0; SameSite=Lax${secureAttr}`;
  };

  const activity = window.__portfolioSessionActivity || (window.__portfolioSessionActivity = {
    lastActivity: Date.now(),
    lastCookieRefresh: 0,
  });
  if ('token' in activity) {
    delete activity.token;
  }

  if (data.token && data.loggedIn && data.action !== 'clear') {
    _privateSessionToken = data.token;
  }

  if (data.action === 'set' && data.token) {
    setCookie(data.token, maxAge);
    activity.lastActivity = Date.now();
    activity.lastCookieRefresh = Date.now();
    if (!disposed) setTriggerValue('cookie_ready', true);
  } else if (data.action === 'clear') {
    clearCookie();
    _privateSessionToken = null;
    activity.lastActivity = Date.now();
    activity.lastCookieRefresh = 0;
  } else if (!data.loggedIn) {
    _privateSessionToken = null;
    activity.lastActivity = Date.now();
    activity.lastCookieRefresh = 0;
  }

  const expire = () => {
    clearCookie();
    _privateSessionToken = null;
    if (!disposed) setTriggerValue('expired', Date.now());
  };

  // Renova o cookie no navegador sem disparar reruns no scroll/clique.
  const onActivity = () => {
    if (!data.loggedIn) return;
    const now = Date.now();
    if (now - activity.lastActivity >= 300000) {
      expire();
      return;
    }
    activity.lastActivity = now;
    if (now - activity.lastCookieRefresh < 20000) return;
    activity.lastCookieRefresh = now;
    if (_privateSessionToken) {
      setCookie(_privateSessionToken, maxAge);
    }
  };

  for (const eventName of ['pointerdown', 'keydown', 'input', 'wheel']) {
    document.addEventListener(eventName, onActivity, { capture: true, passive: true });
  }

  const idleTimer = window.setInterval(() => {
    if (data.loggedIn && Date.now() - activity.lastActivity >= 300000) {
      window.clearInterval(idleTimer);
      expire();
    }
  }, 5000);

  return () => {
    disposed = true;
    window.clearInterval(idleTimer);
    for (const eventName of ['pointerdown', 'keydown', 'input', 'wheel']) {
      document.removeEventListener(eventName, onActivity, true);
    }
  };
}
""",
    )


def acompanhar_navegador(*, action: str = "watch", token: str | None = None, logged_in: bool = False):
    return _browser_renderer()(
        key="portfolio_browser_session",
        height=0,
        data={
            "action": action,
            "token": token if (logged_in and action != "clear") else None,
            "loggedIn": logged_in,
            "cookieName": COOKIE,
        },
        on_cookie_ready_change=lambda: None,
        on_expired_change=lambda: None,
    )
